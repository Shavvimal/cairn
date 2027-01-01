#!/usr/bin/env python3
"""Run the unittest suite on every core, with an empty home for each worker.

Usage:
    uv run python scripts/run-tests.py [--jobs N] [--start-dir DIR] [--durations N]
        [--logs DIR] [--slow-after SECONDS] [--grace SECONDS]

This is what ``make test`` and CI run. It finds the tests as
``python -m unittest discover -s tests`` does, starts N worker processes (N is the number
of cores) and gives each test class to the next free worker. A class is the unit, so its
tests keep their order and its ``setUpClass`` runs once. A module that has a
``setUpModule`` or a ``tearDownModule`` is one unit, so that fixture runs once too.

These hold, so that the parallel run checks as much as one process did:

- The results must be exactly the tests that discovery found. A test with no result, or
  a result that discovery did not ask for, fails the run.
- Each worker has its own ``HOME`` and ``XDG_*`` directories, all empty. A class that
  leaves a file there fails with ``left files in HOME`` and the paths. A file that
  appears after its class ended (a process that the test left running) fails the run at
  the end with ``tests left files in HOME:``.
- A class must leave the environment variables, the working directory and the umask of
  its process as it found them, and no signal handler of its own and no ignored signal.
  A class that does fails, and the worker puts the old state back, so the next class
  does not see it. A handler that a class leaves at the default of the system is put
  back with no error. Other state (a module attribute, a cache) is not checked.
- A worker that ends early, or ends with an exit code other than 0, fails the run. The
  other workers go on with the other classes.

The output of a test (its own and that of the processes it starts) goes to a file. The
report shows it only for a test that failed. Each failure prints as it happens, with the
command that runs that one test again. The report ends with each skipped test and its
reason, and each warning with the number of times it showed. ``--logs DIR`` keeps the
whole output of every worker.

Ctrl-C, SIGTERM and SIGHUP stop the run, unless the run started with that signal ignored
(nohup, a background job of a script). A worker handles signals as one Python process
does: this file installs nothing in it. Ctrl-C in a terminal reaches the workers with the
script, so the ``finally`` blocks of each test run. SIGTERM and SIGHUP reach the script,
and it sends each worker that runs a test one interrupt. A worker that has not ended
after a few seconds is stopped. A worker whose parent is gone ends at its next test.

Exit codes: 0 every test passed, 1 a test failed or a rule above was broken, 2 usage
error, 128 + N stopped by signal N (130 for Ctrl-C).

Standard library only. See CONTRIBUTING.md, "The suite runs in parallel".
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import multiprocessing.connection
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROG = "run-tests"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

# The variables through which the engine finds its per-user directories, and where each
# one sits under a home. tests/homes.py names the same five for the fixture of one test.
HOME_LAYOUT = {
    "HOME": "",
    "XDG_CONFIG_HOME": ".config",
    "XDG_STATE_HOME": ".local/state",
    "XDG_CACHE_HOME": ".cache",
    "XDG_DATA_HOME": ".local/share",
}

# Variables of the person's own setup that would point a test at real files.
SCRUBBED = ("CAIRN_CONFIG", "CODEX_HOME", "CLAUDE_CONFIG_DIR")

# The hygiene test reads the private-terms list from the real home. It is the one file a
# test reads there, so its path goes in by name before HOME changes.
PRIVATE_TERMS = "CAIRN_PRIVATE_TERMS"

NO_RESULT = ""
OK = "ok"
FAIL = "fail"
ERROR = "error"
SKIP = "skip"
EXPECTED_FAILURE = "expected failure"
UNEXPECTED_SUCCESS = "unexpected success"
BAD = (FAIL, ERROR, UNEXPECTED_SUCCESS)

# What the parent sends to a worker, and what a worker sends back.
DISCOVERY = "discovery"
WORKER_FLAG = "--worker"  # how this file starts itself as a worker
LIST = "list"
READY = "ready"
RUN = "run"
CLASSES = "classes"
TEST = "test"
DONE = "done"

OUTPUT_LIMIT = 4000
NAMES_LIMIT = 20
TAIL_LINES = 20
GRACE_S = 5.0
EXIT_WAIT_S = 30.0
RULE = "-" * 70
WARNING_LINE = re.compile(r"^(?P<where>.+:\d+): (?P<what>\w*Warning: .+)$")

# One result: (test id, outcome, seconds, detail). A tuple of built-in types, because a
# class of this file does not unpickle in the parent process.
Record = tuple[str, str, float, str]


def home_env(home: Path) -> dict[str, str]:
    return {name: str(home / sub) if sub else str(home) for name, sub in HOME_LAYOUT.items()}


def left_in(home: Path) -> list[str]:
    """The paths under ``home``, as ``~/...``, at most NAMES_LIMIT of them."""
    found: list[str] = []
    for folder, dirs, files in os.walk(home):
        for name in sorted(dirs + files):
            found.append("~/" + (Path(folder) / name).relative_to(home).as_posix())
            if len(found) >= NAMES_LIMIT:
                return found
    return found


def unit_of(test: unittest.TestCase) -> str:
    """The unit a test runs in: its class, or its module when the module has a fixture
    of its own, which must run once for all the classes of the module."""
    module = sys.modules.get(type(test).__module__)
    if hasattr(module, "setUpModule") or hasattr(module, "tearDownModule"):
        return f"{type(test).__module__} (the module)"
    return f"{type(test).__module__}.{type(test).__qualname__}"


def flatten(suite: unittest.TestSuite, own_suites: list[str]) -> list[unittest.TestCase]:
    """The test cases of a suite. A suite class of a test module's own is named in
    ``own_suites``: its run method would not be called, so the run must fail."""
    tests: list[unittest.TestCase] = []
    if type(suite) is not unittest.TestSuite:
        own_suites.append(f"{type(suite).__module__}.{type(suite).__qualname__}")
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            tests.extend(flatten(item, own_suites))
        else:
            tests.append(item)
    return tests


# ---------------------------------------------------------------------------------------
# The worker process


class Worker:
    """What one worker process holds between classes."""

    conn: multiprocessing.connection.Connection
    home: Path
    log: Path
    log_fd: int
    start_dir: str
    classes: dict[str, list[unittest.TestCase]] | None = None
    own_suites: list[str] = []  # noqa: RUF012 (one process, one Worker)
    units: dict[str, tuple[str, str]] = {}  # noqa: RUF012 (test id: its module, its class)
    pid: int = 0


def only_the_worker() -> None:
    """End a process that a test forked and that went on as if it were the worker. It
    holds the pipe of the worker, and its copy of a result would stand in for the result
    of the worker, also when the worker fails. In one process such a child runs on and
    nobody reads what it reports, so it ends here with no report."""
    if os.getpid() != Worker.pid:
        flush()
        os._exit(0)


def worker_entry(setup: str) -> int:
    """What a worker process runs: this file, started again with WORKER_FLAG."""
    given = json.loads(setup)
    sys.argv = sys.argv[:1]  # a test must not read the worker's own arguments
    conn = multiprocessing.connection.Connection(given["fd"])
    return worker_main(
        conn, given["index"], given["homes"], given["logs"], given["start_dir"], given["terms"]
    )


def worker_main(
    conn: multiprocessing.connection.Connection,
    index: int,
    homes: str,
    logs: str,
    start_dir: str,
    terms: str | None,
) -> int:
    """Take one message after another until the parent says stop, or is gone. The exit
    code: 0, or 1 when a result could not go to the parent."""
    worker_init(conn, index, homes, logs, start_dir, terms)
    try:
        conn.send((READY,))  # it has started: an interrupt now reaches a test or the wait
    except OSError:
        return EXIT_OK  # the run ended while this worker started: the pipe is closed
    while True:
        only_the_worker()
        try:
            message = conn.recv()
        except (EOFError, OSError):
            # The parent closed the pipe: no class is left, or the parent is gone. Linux
            # says "connection reset" when the parent had not read everything.
            return EXIT_OK
        if message is None:
            return EXIT_OK
        kind, name = message
        reply: tuple[object, ...]
        try:
            reply = (CLASSES, *list_classes()) if kind == LIST else (DONE, *run_class(name))
        except BrokenPipeError:
            return EXIT_FAILED  # the parent is gone: a test could not announce itself
        except BaseException:
            # Discovery itself failed, or this file has a fault.
            detail = "the worker failed:\n" + traceback.format_exc()
            reply = (DONE, [], [(name or DISCOVERY, ERROR, 0.0, detail)])
        only_the_worker()
        try:
            conn.send(reply)
        except OSError:
            return EXIT_FAILED  # nobody took the result: that must not look like success


def worker_init(
    conn: multiprocessing.connection.Connection,
    index: int,
    homes: str,
    logs: str,
    start_dir: str,
    terms: str | None,
) -> None:
    Worker.conn = conn
    Worker.pid = os.getpid()
    # A process that a test starts must not hold the pipe to the parent. Nothing else of
    # this process is set for the runner: no signal handler, no thread. A test must see
    # the process that ``python -m unittest`` gives it.
    os.set_inheritable(conn.fileno(), False)
    Worker.home = Path(homes) / f"worker-{index}"
    Worker.home.mkdir()
    Worker.log = Path(logs) / f"worker-{index}.log"
    Worker.start_dir = start_dir
    for name in SCRUBBED:
        os.environ.pop(name, None)
    os.environ.update(home_env(Worker.home))
    if terms is not None:
        os.environ[PRIVATE_TERMS] = terms
    # ``python -m unittest`` has the working directory first on the path. Python put the
    # folder of this file there, and a test must not import from it by accident.
    if sys.path and sys.path[0] == str(Path(__file__).resolve().parent):
        del sys.path[0]
    sys.path.insert(0, os.getcwd())
    flush()
    Worker.log_fd = os.open(Worker.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    output_to_log()


def output_to_log() -> None:
    os.dup2(Worker.log_fd, 1)
    os.dup2(Worker.log_fd, 2)


def flush() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(ValueError, OSError):
            stream.flush()


def discovered() -> dict[str, list[unittest.TestCase]]:
    if Worker.classes is None:
        found: dict[str, list[unittest.TestCase]] = {}
        suite = unittest.TestLoader().discover(Worker.start_dir)
        for test in flatten(suite, Worker.own_suites):
            found.setdefault(unit_of(test), []).append(test)
            module = type(test).__module__
            Worker.units[test.id()] = (module, f"{module}.{type(test).__qualname__}")
        Worker.classes = found
    return Worker.classes


def list_classes() -> tuple[dict[str, list[str]], list[Record]]:
    classes = {name: [test.id() for test in tests] for name, tests in discovered().items()}
    problems = [
        (
            f"{name} (a suite class of a test module)",
            ERROR,
            0.0,
            "load_tests returns a suite class of its own. This script gives each test class "
            "to a worker and would never call the run method of that suite. Return a plain "
            "unittest.TestSuite, and put the check into a test.",
        )
        for name in sorted(set(Worker.own_suites))
    ]
    return classes, problems


class Recorder(unittest.TestResult):
    """One Record for each test, and one for each class or module fixture that fails."""

    def __init__(self) -> None:
        super().__init__()
        self.tests: list[Record] = []
        self.others: list[Record] = []
        self._outcome = NO_RESULT
        self._details: list[str] = []
        self._offset = 0
        self._started = 0.0

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        only_the_worker()
        flush()
        Worker.conn.send((TEST, test.id()))
        self._outcome = NO_RESULT
        self._details = []
        self._offset = os.fstat(Worker.log_fd).st_size
        self._started = time.perf_counter()

    def stopTest(self, test: unittest.TestCase) -> None:
        seconds = time.perf_counter() - self._started
        flush()
        if self._outcome == NO_RESULT:
            # unittest reports every test that finishes. An interrupt leaves none.
            self._outcome = ERROR
            self._details.append("the test ended with no result: it was interrupted")
        if self._outcome in BAD:
            output = output_since(self._offset)
            if output:
                self._details.append("Output of the test:\n" + output)
        self.tests.append((test.id(), self._outcome, seconds, "\n".join(self._details)))
        super().stopTest(test)

    def _note(self, test: object, outcome: str, detail: str) -> None:
        if not isinstance(test, unittest.TestCase):
            # setUpClass, tearDownClass, setUpModule or tearDownModule failed or skipped:
            # unittest reports it on a stand-in object, outside every test.
            self.others.append((str(test), outcome, 0.0, detail))
            return
        rank = (NO_RESULT, OK, SKIP, EXPECTED_FAILURE, UNEXPECTED_SUCCESS, FAIL, ERROR)
        if rank.index(outcome) > rank.index(self._outcome):
            self._outcome = outcome
        if detail:
            self._details.append(detail)

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._note(test, OK, "")

    def addError(self, test, err) -> None:
        super().addError(test, err)
        self._note(test, ERROR, self.errors[-1][1])

    def addFailure(self, test, err) -> None:
        super().addFailure(test, err)
        self._note(test, FAIL, self.failures[-1][1])

    def addSubTest(self, test, subtest, err) -> None:
        super().addSubTest(test, subtest, err)
        if err is None:
            return
        failed = issubclass(err[0], test.failureException)
        text = (self.failures if failed else self.errors)[-1][1]
        self._note(test, FAIL if failed else ERROR, f"{subtest}\n{text}")

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._note(test, SKIP, str(reason))

    def addExpectedFailure(self, test, err) -> None:
        super().addExpectedFailure(test, err)
        self._note(test, EXPECTED_FAILURE, "")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._note(test, UNEXPECTED_SUCCESS, "the test is marked expectedFailure and it passed")


def output_since(offset: int) -> str:
    with open(Worker.log, "rb") as handle:
        handle.seek(offset)
        text = handle.read().decode("utf-8", "replace").strip()
    if len(text) > OUTPUT_LIMIT:
        text = f"[the first {len(text) - OUTPUT_LIMIT} characters are cut]\n" + text[-OUTPUT_LIMIT:]
    return text


def run_class(name: str) -> tuple[list[Record], list[Record]]:
    """The results of the tests of one class, and the errors that belong to no test."""
    # The suite drops each test after it ran, and nothing else holds one, so what a test
    # keeps on itself is released as in one process.
    found = discovered().pop(name)
    ids = collections.Counter(test.id() for test in found)
    suite = unittest.TestSuite(found)
    del found
    before = process_state()
    recorder = Recorder()
    ended = ""
    try:
        # unittest sets the warning filters at the start of a run, after every module is
        # imported, and puts the old ones back at the end. The same here for each unit.
        with warnings.catch_warnings():
            if not sys.warnoptions:
                warnings.simplefilter("default")
            suite.run(recorder)
    except BrokenPipeError:
        raise
    except BaseException:
        # SystemExit in a fixture, or an interrupt. unittest lets both through.
        ended = traceback.format_exc()
    flush()
    output_to_log()
    tests, others = recorder.tests, recorder.others
    if ended:
        others.append((name, ERROR, 0.0, "outside a test, the class ended with:\n" + ended))
    skipped_by_fixture(ids, tests, others)
    changed = restore_process(before)
    if changed:
        detail = (
            "changed its process, and the next class of this worker would see the change:\n"
            + "\n".join(changed)
            + "\nUndo each change in the fixture with addCleanup, for example "
            "patch.dict(os.environ, ...) started in setUp and stopped with addCleanup."
        )
        others.append((f"{name} (the process after the class)", ERROR, 0.0, detail))
    left = left_in(Worker.home)
    if left:
        detail = (
            "left files in HOME:\n"
            + "\n".join(left)
            + "\nA test of this class wrote them, or a process that an earlier test left running."
        )
        others.append((f"{name} (the home after the class)", ERROR, 0.0, detail))
        for entry in Worker.home.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    return tests, others


def skipped_by_fixture(
    ids: collections.Counter[str], tests: list[Record], others: list[Record]
) -> None:
    """A setUpClass or setUpModule that raises SkipTest skips the tests it guards.
    unittest reports one skip for the fixture and runs none of the tests. Here each of
    those tests gets the skip, so the count of results stays the count of tests."""
    skips = [record for record in others if record[1] == SKIP]
    not_run = ids - collections.Counter(record[0] for record in tests)
    used = []
    for name in not_run.elements():
        module, its_class = Worker.units.get(name, ("", ""))
        # unittest names the fixture "setUpClass (module.Class)" or "setUpModule (module)".
        guards = {f"setUpClass ({its_class})", f"setUpModule ({module})"}
        for fixture, _, _, reason in skips:
            if fixture in guards:
                tests.append((name, SKIP, 0.0, f"{fixture}: {reason}"))
                used.append(fixture)
                break
    others[:] = [record for record in others if record[1] != SKIP or record[0] not in used]


@dataclass
class ProcessState:
    env: dict[str, str]
    cwd: str
    umask: int
    handlers: dict[int, Any]


def process_state() -> ProcessState:
    umask = os.umask(0)
    os.umask(umask)
    handlers = {int(signum): signal.getsignal(signum) for signum in signal.valid_signals()}
    return ProcessState(dict(os.environ), os.getcwd(), umask, handlers)


def restore_process(before: ProcessState) -> list[str]:
    """Put the process back as it was before the class, and say what had changed.
    Names only: a value can be a secret of the person who runs the suite."""
    changed = []
    now = dict(os.environ)
    for key in sorted(set(before.env) | set(now)):
        if key not in now:
            changed.append(f"environment variable {key}: removed")
        elif key not in before.env:
            changed.append(f"environment variable {key}: added")
        elif before.env[key] != now[key]:
            changed.append(f"environment variable {key}: changed")
    if changed:
        os.environ.clear()
        os.environ.update(before.env)
    try:
        where = os.getcwd()
    except OSError:
        where = "a directory that is gone"
    if where != before.cwd:
        changed.append(f"working directory: now {where}")
        os.chdir(before.cwd)
    umask = os.umask(before.umask)
    if umask != before.umask:
        changed.append(f"umask: now {umask:03o}")
    for signum, handler in before.handlers.items():
        now_handler = signal.getsignal(signum)
        if now_handler is handler:
            continue
        with contextlib.suppress(OSError, ValueError, TypeError):
            signal.signal(signum, handler)
        # A library that takes its handler away again sets the default of the system,
        # not the handler that was there (asyncio does). That is put back and is no fault.
        if now_handler not in (signal.SIG_DFL, signal.default_int_handler):
            changed.append(f"handler of {signal.Signals(signum).name}")
    return changed


# ---------------------------------------------------------------------------------------
# The parent process


@dataclass
class Slot:
    """One worker, as the parent sees it."""

    index: int
    proc: subprocess.Popen[bytes]
    conn: multiprocessing.connection.Connection
    job: str = ""  # the class it runs now (or "discovery"); empty when it has none
    test: str = ""  # the test it started last
    since: float = 0.0  # when that test, or the job, started
    noted: float = 0.0  # when the parent last said that it still runs
    ran: list[str] = field(default_factory=list)
    ready: bool = False  # it has started, so an interrupt does not hit its start-up
    lost: bool = False

    @property
    def doing(self) -> str:
        return self.test or self.job


@dataclass
class Results:
    tests: list[Record] = field(default_factory=list)
    others: list[Record] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


class Stopped(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class Stop:
    """The signal that stops this run: 0 while it runs, -1 once it ends by itself."""

    signum = 0
    hold = False  # while the workers start: the signal waits until each one is known


def on_signal(signum: int, _frame: object) -> None:
    """The first signal stops the run. A later one changes nothing, because the stop is
    on its way and must not be cut."""
    if Stop.signum == 0:
        Stop.signum = signum
        if not Stop.hold:
            raise Stopped(signum)


def cores() -> int:
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def private_terms() -> str | None:
    if os.environ.get(PRIVATE_TERMS):
        return os.environ[PRIVATE_TERMS]
    home = os.environ.get("HOME")
    config = os.environ.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
    return os.path.join(config, "cairn", "private-terms") if config else None


def rerun_command(start_dir: str, test_id: str) -> str:
    # A module that does not import shows as a stand-in test, named after the module.
    test_id = test_id.removeprefix("unittest.loader._FailedTest.")
    start = Path(start_dir)
    if not start.is_absolute() and len(start.parts) == 1 and (start / "__init__.py").is_file():
        return f"uv run python -m unittest {start.name}.{test_id}"
    return f"uv run python -m unittest discover -s {start_dir} -k {test_id}"


def say(text: str = "") -> None:
    print(text, flush=True)


def report_bad(record: Record, rerun: str | None) -> None:
    test_id, outcome, seconds, detail = record
    say(RULE)
    say(f"{outcome.upper()}: {test_id} ({seconds:.2f}s)")
    if rerun:
        say(f"Rerun: {rerun}")
    say(detail.rstrip())


def names(ids: list[str]) -> str:
    more = f" and {len(ids) - NAMES_LIMIT} more" if len(ids) > NAMES_LIMIT else ""
    return ", ".join(ids[:NAMES_LIMIT]) + more


def incomplete(expected: collections.Counter[str], tests: list[Record]) -> list[str]:
    """What is wrong when the results are not exactly the tests that discovery found."""
    seen = collections.Counter(record[0] for record in tests)
    problems = []
    for label, ids in (
        ("gave no result", sorted((expected - seen).elements())),
        ("gave a result that discovery did not ask for", sorted((seen - expected).elements())),
    ):
        if ids:
            problems.append(f"{len(ids)} tests {label}: {names(ids)}")
    return problems


def wait(proc: subprocess.Popen[bytes], seconds: float) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(max(0.0, seconds))


def ended_with(code: int | None) -> str:
    if code is None:
        return "no exit code"
    return f"signal {-code}" if code < 0 else f"exit code {code}"


def tail_of(log: Path) -> str:
    if not log.is_file():
        return "(it wrote nothing)"
    lines = log.read_text("utf-8", "replace").splitlines()
    return "\n".join(lines[-TAIL_LINES:]) or "(it wrote nothing)"


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=PROG, description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--jobs", type=int, default=0, help="worker processes (default: cores)")
    parser.add_argument("--start-dir", default="tests", help="where discovery starts")
    parser.add_argument("--durations", type=int, default=0, help="print the N slowest tests")
    parser.add_argument("--logs", metavar="DIR", help="keep the output of every worker in DIR")
    parser.add_argument(
        "--slow-after",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="name a test that still runs after this time (default: 60)",
    )
    parser.add_argument(
        "--grace",
        type=float,
        default=GRACE_S,
        metavar="SECONDS",
        help=f"after a signal, stop a worker that has not ended by then (default: {GRACE_S:g})",
    )
    args = parser.parse_args(argv)
    if args.jobs < 0 or args.durations < 0 or args.slow_after <= 0 or args.grace < 0:
        parser.error("--jobs, --durations and --grace take 0 or more, --slow-after more than 0")
    if not Path(args.start_dir).is_dir():
        parser.error(f"no directory {args.start_dir}")
    if args.logs and Path(args.logs).exists() and not Path(args.logs).is_dir():
        parser.error(f"--logs takes a directory, and {args.logs} is a file")
    return args


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [WORKER_FLAG]:
        return worker_entry(argv[1])
    args = parse(argv)
    if hasattr(sys.stdout, "reconfigure"):
        # A failure message can hold text that the terminal encoding cannot write.
        sys.stdout.reconfigure(errors="backslashreplace")
    root = Path(tempfile.mkdtemp(prefix="cairn-tests-"))
    homes, logs = root / "homes", root / "logs"
    homes.mkdir()
    logs.mkdir()
    slots: list[Slot] = []
    for handled in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # A run that started with a signal ignored (nohup, a background job) goes on
        # ignoring it.
        if signal.getsignal(handled) is not signal.SIG_IGN:
            signal.signal(handled, on_signal)
    try:
        return run(args, args.jobs or cores(), homes, logs, slots)
    except Stopped as stop:
        # Ctrl-C in a terminal went to the workers too. Another signal came to this
        # process, so the workers get their interrupt from here.
        stop_workers(slots, stop.signum != signal.SIGINT, args.grace)
        try:
            say(f"\n{PROG}: stopped by signal {stop.signum}")
            for slot in slots:
                if slot.job:
                    say(f"{PROG}: worker {slot.index} was in {slot.doing}")
        except OSError:
            # A hang-up can mean that the terminal is gone. Python must not fail on it
            # again when it ends, or the exit code would not be that of the signal.
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115
        return 128 + stop.signum
    finally:
        Stop.signum = Stop.signum or -1  # a signal from here on changes nothing
        for slot in slots:
            if slot.proc.poll() is None:
                slot.proc.kill()
                slot.proc.wait()
        try:
            if args.logs:
                shutil.copytree(logs, args.logs, dirs_exist_ok=True)
        finally:
            shutil.rmtree(root, ignore_errors=True)


def stop_workers(slots: list[Slot], interrupt: bool, grace: float) -> None:
    """Let each worker end, then wait. The caller stops the ones that have not ended.
    With ``interrupt``, a worker that runs a class gets SIGINT, which Python turns into
    KeyboardInterrupt in the test, so its finally blocks run. A worker with no class, or
    one that is still starting, ends when its pipe closes."""
    for slot in slots:
        with contextlib.suppress(EOFError, OSError):
            while slot.conn.poll(0):  # what it sent and this process has not read yet
                if slot.conn.recv()[0] == READY:
                    slot.ready = True
        with contextlib.suppress(OSError):
            slot.conn.close()
        if interrupt and slot.ready and slot.job and slot.proc.poll() is None:
            with contextlib.suppress(OSError):
                slot.proc.send_signal(signal.SIGINT)
    deadline = time.monotonic() + grace
    for slot in slots:
        wait(slot.proc, deadline - time.monotonic())


def run(args: argparse.Namespace, jobs: int, homes: Path, logs: Path, slots: list[Slot]) -> int:
    started = time.monotonic()
    results = Results()
    terms = private_terms()
    Stop.hold = True  # a signal now would leave a worker that this process does not know
    for index in range(jobs):
        ours, theirs = multiprocessing.connection.Pipe()
        setup = {
            "fd": theirs.fileno(),
            "index": index,
            "homes": str(homes),
            "logs": str(logs),
            "start_dir": args.start_dir,
            "terms": terms,
        }
        # A plain process of this file, in the process group of this one, so a terminal
        # reaches it and the processes of its tests as it reaches one process. It gets the
        # interpreter options that the standard library passes on to a child (-W, -O, -B,
        # -I and most of -X): one function lists them, and multiprocessing calls it too.
        # Standard input is empty, so a test that reads it does not wait for a person.
        proc = subprocess.Popen(
            [
                sys.executable,
                *subprocess._args_from_interpreter_flags(),  # type: ignore[attr-defined]
                str(Path(__file__).resolve()),
                WORKER_FLAG,
                json.dumps(setup),
            ],
            pass_fds=(theirs.fileno(),),
            stdin=subprocess.DEVNULL,
        )
        theirs.close()
        slots.append(Slot(index, proc, ours))
    Stop.hold = False
    if Stop.signum:
        raise Stopped(Stop.signum)

    expected: collections.Counter[str] = collections.Counter()
    queue: collections.deque[str] = collections.deque()
    first = slots[0]
    first.job, first.since, first.noted = DISCOVERY, time.monotonic(), time.monotonic()
    first.conn.send((LIST, ""))
    while any(slot.job for slot in slots):
        busy = [slot for slot in slots if slot.job]
        multiprocessing.connection.wait(
            [slot.conn for slot in busy], timeout=min(1.0, args.slow_after)
        )
        for slot in busy:
            # Ask first whether the worker is gone, then read what it sent before that. A
            # process that a test left can hold the pipe open, so its end says nothing.
            gone = slot.proc.poll() is not None
            now = time.monotonic()
            while slot.job and slot.conn.poll(0):
                try:
                    message = slot.conn.recv()
                except (EOFError, OSError):
                    gone = True
                    break
                if message[0] == READY:
                    slot.ready = True
                elif message[0] == TEST:
                    slot.test, slot.since, slot.noted = message[1], now, now
                elif message[0] == CLASSES:
                    _, classes, of_others = message
                    take(slot, [], of_others, args.start_dir, results)
                    for ids in classes.values():
                        expected.update(ids)
                    # The classes with the most tests start first, so a big one does not
                    # start last and leave the other workers with nothing to do.
                    queue.extend(sorted(classes, key=lambda name: (-len(classes[name]), name)))
                    slot.job = ""
                    for idle in slots:
                        if not idle.job and not idle.lost:
                            feed(idle, queue, logs, results)
                else:
                    _, of_tests, of_others = message
                    take(slot, of_tests, of_others, args.start_dir, results)
                    if slot.job != DISCOVERY:
                        slot.ran.append(slot.job)
                    feed(slot, queue, logs, results)
            if slot.job and gone:
                lose(slot, logs, results)
        now = time.monotonic()
        for slot in slots:
            if slot.job and now - slot.noted >= args.slow_after:
                say(f"{PROG}: still running after {now - slot.since:.0f}s: {slot.doing}")
                slot.noted = now

    for slot in slots:
        with contextlib.suppress(OSError):
            slot.conn.close()  # a worker that waits for a class ends when the pipe closes
    for slot in slots:
        if slot.lost:
            continue
        wait(slot.proc, EXIT_WAIT_S)
        if slot.proc.poll() is None:
            results.problems.append(
                f"worker {slot.index} did not end {EXIT_WAIT_S:.0f}s after its last class. "
                "A test left a thread or a handler that keeps the process. Its last output:\n"
                + tail_of(logs / f"worker-{slot.index}.log")
            )
        elif slot.proc.returncode != 0:
            results.problems.append(
                f"worker {slot.index} ended with {ended_with(slot.proc.returncode)} after its "
                "last class. Something that a test left to run at exit failed. Its last "
                "output:\n" + tail_of(logs / f"worker-{slot.index}.log")
            )
    results.problems.extend(incomplete(expected, results.tests))
    left = [path for home in sorted(homes.iterdir()) for path in left_in(home)][:NAMES_LIMIT]
    if left:
        results.problems.append("tests left files in HOME:\n" + "\n".join(left))
    return summary(args, jobs, results, logs, time.monotonic() - started)


def take(
    slot: Slot, tests: list[Record], others: list[Record], start_dir: str, results: Results
) -> None:
    """Keep the results of one class and print the bad ones."""
    results.tests.extend(tests)
    results.others.extend(others)
    bad = False
    for record in tests:
        if record[1] in BAD:
            bad = True
            report_bad(record, rerun_command(start_dir, record[0]))
    for record in others:
        if record[1] in BAD:
            bad = True
            report_bad(record, None)
    if bad and slot.ran:
        say(f"Before {slot.job}, the same process ran: {', '.join(slot.ran)}")


def feed(slot: Slot, queue: collections.deque[str], logs: Path, results: Results) -> None:
    """Give the worker its next class. With none left, close its pipe: it ends."""
    slot.job, slot.test = "", ""
    try:
        if queue:
            slot.conn.send((RUN, queue[0]))
            slot.job, slot.since, slot.noted = queue.popleft(), time.monotonic(), time.monotonic()
        else:
            slot.conn.close()
    except OSError:
        lose(slot, logs, results)


def lose(slot: Slot, logs: Path, results: Results) -> None:
    """The worker ended before it gave its result."""
    wait(slot.proc, GRACE_S)
    doing = slot.doing or "nothing"
    say(RULE)
    say(
        f"ERROR: worker {slot.index} ended with {ended_with(slot.proc.returncode)} while it "
        f"ran {doing}. A test ended the process, or the system stopped it. Its last output:"
    )
    say(tail_of(logs / f"worker-{slot.index}.log"))
    results.problems.append(
        f"worker {slot.index} ended with {ended_with(slot.proc.returncode)} while it ran {doing}"
    )
    slot.job, slot.test, slot.lost = "", "", True


def warnings_in(logs: Path) -> tuple[collections.Counter[str], int]:
    """Each warning line of the workers with its count, and the number of threads that
    ended with an exception. One process printed these among the dots."""
    found: collections.Counter[str] = collections.Counter()
    threads = 0
    here = os.getcwd() + os.sep
    for log in sorted(logs.glob("*.log")):
        for line in log.read_text("utf-8", "replace").splitlines():
            match = WARNING_LINE.match(line)
            if match:
                found[f"{match['where'].removeprefix(here)}: {match['what']}"] += 1
            elif line.startswith("Exception in thread "):
                threads += 1
    return found, threads


def summary(args: argparse.Namespace, jobs: int, results: Results, logs: Path, wall: float) -> int:
    tests, others, problems = results.tests, results.others, results.problems
    if args.durations:
        say(RULE)
        say("Slowest test durations")
        for test_id, _, seconds, _ in sorted(tests, key=lambda r: -r[2])[: args.durations]:
            say(f"{seconds:.3f}s     {test_id}")
    shown, threads = warnings_in(logs)
    if shown or threads:
        say(RULE)
        say(f"Warnings ({len(shown)}):")
        for line, count in shown.most_common(NAMES_LIMIT):
            say(f"  {count}x {line}")
        if len(shown) > NAMES_LIMIT:
            say(f"  and {len(shown) - NAMES_LIMIT} more")
        if threads:
            say(f"  {threads} threads ended with an exception that no test caught")
        say("  Run with --logs DIR to keep the whole output.")
    skipped = [record for record in [*tests, *others] if record[1] == SKIP]
    if skipped:
        say(RULE)
        say(f"Skipped ({len(skipped)}):")
        for test_id, _, _, reason in sorted(skipped):
            say(f"  {test_id}: {reason}")
    for problem in problems:
        say(RULE)
        say(f"ERROR: {problem}")
    say(RULE)
    serial = sum(record[2] for record in tests)
    say(
        f"Ran {len(tests)} tests in {wall:.1f}s on {jobs} workers "
        f"(the tests took {serial:.1f}s in total)"
    )
    counts = collections.Counter(record[1] for record in [*tests, *others])
    parts = [
        f"{label}={counts[outcome]}"
        for label, outcome in (
            ("failures", FAIL),
            ("errors", ERROR),
            ("skipped", SKIP),
            ("expected failures", EXPECTED_FAILURE),
            ("unexpected successes", UNEXPECTED_SUCCESS),
        )
        if counts[outcome]
    ]
    if problems:
        parts.append(f"problems={len(problems)}")
    tail = f" ({', '.join(parts)})" if parts else ""
    failed = bool(problems) or any(counts[outcome] for outcome in BAD) or not tests
    if not tests and not problems:
        say("ERROR: discovery found no test")
    say(("FAILED" if failed else "OK") + tail)
    return EXIT_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
