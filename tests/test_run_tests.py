"""scripts/run-tests.py against a tiny invented suite.

Each test writes test files into a temp dir and runs the script there as a subprocess
with the same interpreter, so the assertions cover its real exit code and its report.
"""

from __future__ import annotations

import collections
import contextlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from tests.homes import home_env

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run-tests.py"
DEADLINE_S = 60

# A test of the invented suite calls this to say that it ran, and in which process.
SEEN = """\
import os


def seen(test):
    line = f"{os.getpid()} {test.id()}\\n".encode()
    fd = os.open(os.environ["SEEN_FILE"], os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    os.write(fd, line)
    os.close(fd)
"""

# A test that says where it runs and then waits for the file "release".
WAITS = """\
import os
import time
import unittest
from pathlib import Path

MARKS = Path(os.environ["MARKS"])


class WaitTest(unittest.TestCase):
    def test_waits(self):
        deadline = time.monotonic() + 60
        try:
            # Inside the try block: whoever sees this file can send the interrupt at once.
            (MARKS / "pid").write_text(str(os.getpid()))
            while not (MARKS / "release").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
        finally:
            # A clean-up that takes time: a second interrupt would cut it short.
            time.sleep(0.3)
            (MARKS / "cleaned").write_text("x")
"""

# A test that takes an interrupt and goes on, so the script has to stop its worker.
STUBBORN = """\
import os
import time
import unittest
from pathlib import Path

MARKS = Path(os.environ["MARKS"])


class StubbornTest(unittest.TestCase):
    def test_goes_on(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                # Inside the try block: whoever sees this file can send the signal at once.
                (MARKS / "pid").write_text(str(os.getpid()))
                time.sleep(0.01)
            except KeyboardInterrupt:
                (MARKS / "caught").write_text("x")
"""

# Start the script the way a shell starts a background job: with the interrupt ignored.
IGNORES_INTERRUPT = (
    "import os, signal, sys\n"
    "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
)


class RunnerFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cairn-run-tests-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.suite = self.tmp / "tests"
        self.suite.mkdir()
        (self.suite / "__init__.py").write_text("", "utf-8")
        (self.suite / "seen.py").write_text(SEEN, "utf-8")
        self.seen_file = self.tmp / "seen.txt"
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        self.env = {
            **os.environ,
            **home_env(self.tmp),
            "TMPDIR": str(self.scratch),
            "SEEN_FILE": str(self.seen_file),
            "MARKS": str(self.tmp),
            "CAIRN_CONFIG": str(self.tmp / "a-real-config.json"),
        }
        self.env.pop("CAIRN_PRIVATE_TERMS", None)

    def write(self, name: str, body: str) -> None:
        (self.suite / name).write_text(textwrap.dedent(body), "utf-8")

    def run_suite(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--jobs", "2", *args],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def start_suite(self, *args: str, interrupt_ignored: bool = False) -> subprocess.Popen[str]:
        """The script in a process group of its own, so that a test can tell when the
        script and every worker are gone. The group is stopped when the test ends."""
        python = (
            [sys.executable, "-c", IGNORES_INTERRUPT] if interrupt_ignored else [sys.executable]
        )
        proc = subprocess.Popen(
            [*python, str(SCRIPT), "--jobs", "2", *args],
            cwd=self.tmp,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(proc.stdout.close)  # type: ignore[union-attr]
        self.addCleanup(proc.wait)
        self.addCleanup(self.stop_group, proc.pid)
        return proc

    @staticmethod
    def stop_group(group: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGKILL)

    def wait_for(self, what: str, ready) -> None:
        deadline = time.monotonic() + DEADLINE_S
        while not ready():
            self.assertLess(time.monotonic(), deadline, f"waited {DEADLINE_S}s for {what}")
            time.sleep(0.01)

    def group_is_gone(self, group: int) -> bool:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def seen(self) -> list[tuple[str, str]]:
        lines = self.seen_file.read_text("utf-8").splitlines()
        return [(line.split()[0], line.split()[1]) for line in lines]


class TestEveryTestRuns(RunnerFixture):
    def test_each_test_runs_once_and_a_class_stays_in_one_process_in_order(self):
        for module in ("test_a", "test_b", "test_c"):
            self.write(
                f"{module}.py",
                """\
                import unittest

                from tests.seen import seen


                class OneTest(unittest.TestCase):
                    def test_1(self):
                        seen(self)

                    def test_2(self):
                        seen(self)

                    def test_3(self):
                        seen(self)


                class TwoTest(unittest.TestCase):
                    def test_1(self):
                        seen(self)
                """,
            )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Ran 12 tests in ", done.stdout)
        self.assertIn(" on 2 workers ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "OK")
        ran = self.seen()
        expected = sorted(
            f"{module}.{cls}.test_{n}"
            for module in ("test_a", "test_b", "test_c")
            for cls, count in (("OneTest", 3), ("TwoTest", 1))
            for n in range(1, count + 1)
        )
        self.assertEqual(sorted(test for _, test in ran), expected)
        for module in ("test_a", "test_b", "test_c"):
            of_class = [(pid, test) for pid, test in ran if test.startswith(f"{module}.OneTest.")]
            self.assertEqual(len({pid for pid, _ in of_class}), 1, of_class)
            self.assertEqual([test[-1] for _, test in of_class], ["1", "2", "3"])
        self.assertEqual(len({pid for pid, _ in ran}), 2, "both workers ran classes")
        # The runner's own temporary directory is gone.
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_class_that_two_modules_hold_runs_in_both_as_in_one_process(self):
        self.write(
            "test_a.py",
            """\
            import unittest

            from tests.seen import seen


            class SharedTest(unittest.TestCase):
                def test_x(self):
                    seen(self)
            """,
        )
        self.write("test_b.py", "from test_a import SharedTest\n")
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Ran 2 tests in ", done.stdout)
        self.assertEqual([test for _, test in self.seen()], ["test_a.SharedTest.test_x"] * 2)

    def test_a_suite_with_no_test_fails(self):
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("discovery found no test", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED")

    def test_a_start_dir_that_is_missing_is_a_usage_error(self):
        done = self.run_suite("--start-dir", "nowhere")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("no directory nowhere", done.stderr)


class TestFailuresShow(RunnerFixture):
    def test_a_failure_exits_1_with_its_traceback_its_output_and_the_rerun_command(self):
        self.write(
            "test_demo.py",
            """\
            import subprocess
            import sys
            import unittest


            class DemoTest(unittest.TestCase):
                def test_bad(self):
                    print("said-by-the-test")
                    subprocess.run([sys.executable, "-c", "print('said-by-its-child')"], check=True)
                    self.assertEqual(1, 2)

                def test_good(self):
                    print("said-by-a-passing-test")
            """,
        )
        logs = self.tmp / "kept-logs"
        done = self.run_suite("--logs", str(logs))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("FAIL: test_demo.DemoTest.test_bad (", done.stdout)
        self.assertIn("AssertionError: 1 != 2", done.stdout)
        self.assertIn(
            "Rerun: uv run python -m unittest tests.test_demo.DemoTest.test_bad", done.stdout
        )
        self.assertIn("said-by-the-test", done.stdout)
        self.assertIn("said-by-its-child", done.stdout)
        self.assertNotIn("said-by-a-passing-test", done.stdout + done.stderr)
        self.assertIn("Ran 2 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (failures=1)")
        # --logs keeps what every test wrote, the passing ones too.
        kept = "".join(path.read_text("utf-8") for path in sorted(logs.glob("worker-*.log")))
        self.assertIn("said-by-a-passing-test", kept)

    def test_an_error_a_failed_subtest_and_an_unexpected_success_each_fail_the_run(self):
        cases = {
            "error": (
                "def test_x(self):\n        raise RuntimeError('boom')",
                "ERROR: ",
                "errors=1",
            ),
            "subtest": (
                "def test_x(self):\n        for n in (1, 2):\n"
                "            with self.subTest(n=n):\n                self.assertEqual(n, 1)",
                "(n=2)",
                "failures=1",
            ),
            "unexpected": (
                "@unittest.expectedFailure\n    def test_x(self):\n        pass",
                "UNEXPECTED SUCCESS: ",
                "unexpected successes=1",
            ),
        }
        for name, (body, shown, count) in cases.items():
            with self.subTest(name):
                for old in self.suite.glob("test_*.py"):
                    old.unlink()
                self.write(
                    f"test_{name}.py",
                    f"import unittest\n\n\nclass CaseTest(unittest.TestCase):\n    {body}\n",
                )
                done = self.run_suite()
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(shown, done.stdout)
                self.assertEqual(done.stdout.splitlines()[-1], f"FAILED ({count})")

    def test_a_failure_text_that_the_terminal_cannot_write_keeps_the_report_whole(self):
        self.write(
            "test_odd.py",
            """\
            import unittest


            class OddTest(unittest.TestCase):
                def test_odd(self):
                    self.fail(chr(0xDCFF) + " is half of a pair")
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("is half of a pair", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (failures=1)")

    def test_a_skip_is_listed_with_its_reason_and_does_not_fail(self):
        self.write(
            "test_skip.py",
            """\
            import unittest


            class SkipTest(unittest.TestCase):
                def test_ok(self):
                    pass

                def test_skipped(self):
                    self.skipTest("no rg on this machine")

                @unittest.skip(404)
                def test_skipped_with_a_number(self):
                    pass
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Skipped (2):", done.stdout)
        self.assertIn("  test_skip.SkipTest.test_skipped: no rg on this machine", done.stdout)
        self.assertIn("  test_skip.SkipTest.test_skipped_with_a_number: 404", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "OK (skipped=2)")

    def test_a_class_or_module_fixture_that_skips_skips_each_test_it_guards(self):
        self.write(
            "test_skipcls.py",
            """\
            import unittest


            class SkipClsTest(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("no rex here")

                def test_one(self):
                    raise AssertionError("must not run")

                def test_two(self):
                    raise AssertionError("must not run")
            """,
        )
        self.write(
            "test_skipmod.py",
            """\
            import unittest


            def setUpModule():
                raise unittest.SkipTest("no node here")


            class SkipModTest(unittest.TestCase):
                def test_one(self):
                    raise AssertionError("must not run")
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Skipped (3):", done.stdout)
        self.assertIn(
            "  test_skipcls.SkipClsTest.test_two: setUpClass (test_skipcls.SkipClsTest): no rex here",
            done.stdout,
        )
        self.assertIn(
            "  test_skipmod.SkipModTest.test_one: setUpModule (test_skipmod): no node here",
            done.stdout,
        )
        self.assertIn("Ran 3 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "OK (skipped=3)")

    def test_a_warning_shows_once_with_its_count(self):
        self.write(
            "test_warn.py",
            """\
            import unittest
            import warnings


            class WarnTest(unittest.TestCase):
                def test_one(self):
                    warnings.warn("the old way", DeprecationWarning)

                def test_two(self):
                    pass
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Warnings (1):", done.stdout)
        self.assertRegex(
            done.stdout, r"  1x tests/test_warn\.py:\d+: DeprecationWarning: the old way"
        )
        self.assertEqual(done.stdout.splitlines()[-1], "OK")

    def test_a_module_that_does_not_import_fails_the_run(self):
        self.write("test_broken.py", "import a_module_that_is_not_there\n")
        self.write(
            "test_fine.py",
            "import unittest\n\n\nclass FineTest(unittest.TestCase):\n    def test_ok(self):\n        pass\n",
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("a_module_that_is_not_there", done.stdout)
        self.assertIn("Rerun: uv run python -m unittest tests.test_broken\n", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=1)")

    def test_a_suite_class_of_a_test_module_fails_the_run(self):
        # Its run method would never be called, so whatever it checks would pass unseen.
        self.write(
            "test_own.py",
            """\
            import unittest


            class OwnSuite(unittest.TestSuite):
                def run(self, result, debug=False):
                    super().run(result, debug)
                    raise RuntimeError("a check of the whole suite failed")


            class InsideTest(unittest.TestCase):
                def test_ok(self):
                    pass


            def load_tests(loader, tests, pattern):
                return OwnSuite(tests)
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: test_own.OwnSuite (a suite class of a test module)", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=1)")

    def test_a_test_can_choose_the_start_method_of_its_own_processes(self):
        # A worker is itself started by multiprocessing. That must not show in a test.
        self.write(
            "test_method.py",
            """\
            import multiprocessing
            import unittest


            class MethodTest(unittest.TestCase):
                def test_sets_it(self):
                    multiprocessing.set_start_method("spawn")
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_setupclass_that_fails_is_shown_and_its_tests_count_as_not_run(self):
        self.write(
            "test_cls.py",
            """\
            import unittest


            class ClsTest(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise RuntimeError("the class fixture broke")

                def test_one(self):
                    pass
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: setUpClass (test_cls.ClsTest)", done.stdout)
        self.assertIn("the class fixture broke", done.stdout)
        self.assertIn("1 tests gave no result: test_cls.ClsTest.test_one", done.stdout)

    def test_a_fixture_that_exits_with_code_0_still_fails_the_run(self):
        self.write(
            "test_exit.py",
            """\
            import os
            import sys
            import unittest


            class AExitTest(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    os.environ["LEFT_BY_THE_FIXTURE"] = "1"
                    sys.exit(0)

                def test_one(self):
                    pass


            class BNextTest(unittest.TestCase):
                def test_is_not_blamed(self):
                    assert "LEFT_BY_THE_FIXTURE" not in os.environ
            """,
        )
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: test_exit.AExitTest (0.00s)", done.stdout)
        self.assertIn("outside a test, the class ended with:", done.stdout)
        self.assertIn("SystemExit: 0", done.stdout)
        self.assertIn("ERROR: test_exit.AExitTest (the process after the class)", done.stdout)
        self.assertIn("1 tests gave no result: test_exit.AExitTest.test_one", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=2, problems=1)")


class TestAWorkerThatEnds(RunnerFixture):
    DIES = """\
        import os
        import unittest

        from tests.seen import seen


        class DieTest(unittest.TestCase):
            def test_ends_the_process(self):
                print("last-words", flush=True)
                os._exit(3)


        class OtherTest(unittest.TestCase):
            def test_ok(self):
                seen(self)
        """

    def test_the_run_fails_and_names_the_test_and_the_other_worker_goes_on(self):
        self.write("test_die.py", self.DIES)
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(
            "ERROR: worker 0 ended with exit code 3 while it ran "
            "test_die.DieTest.test_ends_the_process",
            done.stdout,
        )
        self.assertIn("last-words", done.stdout)
        self.assertIn("1 tests gave no result: test_die.DieTest.test_ends_the_process", done.stdout)
        self.assertEqual([test for _, test in self.seen()], ["test_die.OtherTest.test_ok"])
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (problems=2)")
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_with_no_worker_left_the_classes_that_wait_count_as_not_run(self):
        self.write("test_die.py", self.DIES)
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("2 tests gave no result: ", done.stdout)
        self.assertFalse(self.seen_file.exists())

    def test_a_child_of_a_dead_worker_that_holds_its_pipe_does_not_hold_the_run(self):
        self.write(
            "test_fork.py",
            """\
            import os
            import time
            import unittest


            class ForkTest(unittest.TestCase):
                def test_leaves_a_child_and_ends_the_process(self):
                    script = os.getppid()
                    if os.fork() == 0:
                        # The child holds every descriptor of the worker for as long as
                        # the script lives, and 60 s at most.
                        deadline = time.monotonic() + 60
                        while time.monotonic() < deadline:
                            try:
                                os.kill(script, 0)
                            except ProcessLookupError:
                                break
                            time.sleep(0.01)
                        os._exit(0)
                    os._exit(3)
            """,
        )
        # The run must not wait for the child. A run that waits ends only when the limit
        # of subprocess.run here (30 s) stops the script, and the test fails. The output
        # goes to a file: the child also holds the output of the script, so a pipe would
        # stay open for as long as the child lives.
        report = self.tmp / "report.txt"
        with open(report, "w", encoding="utf-8") as out:
            done = subprocess.run(
                [sys.executable, str(SCRIPT), "--jobs", "2"],
                cwd=self.tmp,
                env=self.env,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=30,
            )
        text = report.read_text("utf-8")
        self.assertEqual(done.returncode, 1, text)
        self.assertIn("worker 0 ended with exit code 3 while it ran", text)

    def test_a_test_that_interrupts_itself_is_an_error_and_the_next_class_runs(self):
        self.write(
            "test_int.py",
            """\
            import unittest

            from tests.seen import seen


            class AIntTest(unittest.TestCase):
                def test_interrupts(self):
                    raise KeyboardInterrupt


            class BNextTest(unittest.TestCase):
                def test_runs(self):
                    seen(self)
            """,
        )
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: test_int.AIntTest.test_interrupts (", done.stdout)
        self.assertIn("the test ended with no result: it was interrupted", done.stdout)
        self.assertEqual([test for _, test in self.seen()], ["test_int.BNextTest.test_runs"])
        self.assertIn("Ran 2 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=2)")

    def test_an_exit_code_after_the_last_class_fails_the_run(self):
        self.write(
            "test_atexit.py",
            """\
            import atexit
            import os
            import unittest


            class AtExitTest(unittest.TestCase):
                def test_leaves_a_handler(self):
                    atexit.register(os._exit, 3)
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("worker 0 ended with exit code 3 after its last class", done.stdout)
        self.assertIn("Ran 1 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (problems=1)")


class TestTheHome(RunnerFixture):
    def test_a_test_sees_an_empty_home_of_its_worker_and_no_variable_of_the_person(self):
        self.write(
            "test_env.py",
            """\
            import json
            import os
            import unittest
            from pathlib import Path

            NAMES = (
                "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                "CAIRN_CONFIG", "CAIRN_PRIVATE_TERMS",
            )


            class EnvTest(unittest.TestCase):
                def test_env(self):
                    home = Path(os.environ["HOME"])
                    found = {name: os.environ.get(name) for name in NAMES}
                    found["home_holds"] = sorted(path.name for path in home.iterdir())
                    Path(os.environ["MARKS"], "env.json").write_text(json.dumps(found))
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        found = json.loads((self.tmp / "env.json").read_text("utf-8"))
        home = Path(found["HOME"])
        self.assertNotEqual(found["HOME"], self.env["HOME"])
        self.assertEqual(found["home_holds"], [])
        self.assertEqual(found["XDG_CONFIG_HOME"], str(home / ".config"))
        self.assertEqual(found["XDG_STATE_HOME"], str(home / ".local" / "state"))
        self.assertEqual(found["XDG_CACHE_HOME"], str(home / ".cache"))
        self.assertEqual(found["XDG_DATA_HOME"], str(home / ".local" / "share"))
        self.assertIsNone(found["CAIRN_CONFIG"])
        # The one file a test reads in the real home: its path, from before HOME changed.
        self.assertEqual(
            found["CAIRN_PRIVATE_TERMS"],
            str(Path(self.env["XDG_CONFIG_HOME"]) / "cairn" / "private-terms"),
        )

    def test_a_class_that_leaves_a_file_in_its_home_fails_and_is_named(self):
        self.write(
            "test_leak.py",
            """\
            import os
            import unittest
            from pathlib import Path


            class LeakTest(unittest.TestCase):
                def test_writes_a_catalog(self):
                    folder = Path(os.environ["XDG_STATE_HOME"], "cairn")
                    folder.mkdir(parents=True)
                    (folder / "catalog.json").write_text("{}")


            class LaterTest(unittest.TestCase):
                def test_the_home_is_empty_again(self):
                    assert list(Path(os.environ["HOME"]).iterdir()) == []
            """,
        )
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: test_leak.LeakTest (the home after the class)", done.stdout)
        self.assertIn("left files in HOME:", done.stdout)
        self.assertIn("~/.local/state/cairn/catalog.json", done.stdout)
        self.assertIn("Ran 2 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=1)")

    def test_a_file_that_a_process_writes_after_its_test_fails_the_run(self):
        # LateTest starts a process that waits for the file "go" and then writes into the
        # home. GoTest writes "go" only after LateTest returned, and waits for the write.
        self.write(
            "test_late.py",
            """\
            import os
            import subprocess
            import sys
            import time
            import unittest
            from pathlib import Path

            MARKS = Path(os.environ["MARKS"])
            WRITER = (
                "import os, time, pathlib\\n"
                "marks = pathlib.Path(os.environ['MARKS'])\\n"
                "while not (marks / 'go').exists():\\n"
                "    time.sleep(0.01)\\n"
                "pathlib.Path(os.environ['HOME'], 'late.txt').write_text('x')\\n"
                "(marks / 'written').write_text('x')\\n"
            )


            class GoTest(unittest.TestCase):
                def test_go(self):
                    deadline = time.monotonic() + 60
                    while not (MARKS / "started").exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    (MARKS / "go").write_text("x")
                    while not (MARKS / "written").exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)


            class LateTest(unittest.TestCase):
                def test_leaves_a_process(self):
                    subprocess.Popen([sys.executable, "-c", WRITER], start_new_session=True)
                    (MARKS / "started").write_text("x")
            """,
        )
        done = self.run_suite()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("left files in HOME:", done.stdout)
        self.assertIn("~/late.txt", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1].split(" ")[0], "FAILED")


class TestAClassLeavesItsProcessAsItFoundIt(RunnerFixture):
    def test_a_changed_environment_or_directory_fails_the_class_and_is_put_back(self):
        self.write(
            "test_state.py",
            """\
            import os
            import signal
            import unittest


            class ALeakTest(unittest.TestCase):
                def test_changes_the_process(self):
                    os.environ["LEAKED_TOKEN"] = "value-that-must-not-print"
                    os.environ["HOME"] = os.environ["MARKS"]
                    del os.environ["XDG_CACHE_HOME"]
                    os.chdir(os.environ["MARKS"] + "/tests")
                    os.umask(0o077)
                    signal.signal(signal.SIGUSR1, signal.SIG_IGN)


            class BLaterTest(unittest.TestCase):
                def test_sees_none_of_it(self):
                    umask = os.umask(0)
                    os.umask(umask)
                    assert umask != 0o077
                    assert signal.getsignal(signal.SIGUSR1) is signal.SIG_DFL
                    assert "LEAKED_TOKEN" not in os.environ
                    assert os.environ["HOME"] != os.environ["MARKS"]
                    assert "XDG_CACHE_HOME" in os.environ
                    assert os.path.samefile(os.getcwd(), os.environ["MARKS"])
            """,
        )
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("ERROR: test_state.ALeakTest (the process after the class)", done.stdout)
        self.assertIn("environment variable LEAKED_TOKEN: added", done.stdout)
        self.assertIn("environment variable HOME: changed", done.stdout)
        self.assertIn("environment variable XDG_CACHE_HOME: removed", done.stdout)
        self.assertIn("working directory: now ", done.stdout)
        self.assertIn("umask: now 077", done.stdout)
        self.assertIn("handler of SIGUSR1", done.stdout)
        self.assertNotIn("value-that-must-not-print", done.stdout + done.stderr)
        self.assertIn("Ran 2 tests in ", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (errors=1)")

    def test_a_class_that_closes_the_output_does_not_take_it_from_the_next_class(self):
        self.write(
            "test_fds.py",
            """\
            import os
            import unittest


            class ACloseTest(unittest.TestCase):
                def test_closes_the_output(self):
                    os.close(1)
                    os.close(2)


            class BFailTest(unittest.TestCase):
                def test_prints_and_fails(self):
                    print("after-the-close")
                    self.fail("on purpose")
            """,
        )
        done = self.run_suite("--jobs", "1")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("after-the-close", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1], "FAILED (failures=1)")


class TestStopping(RunnerFixture):
    def test_a_test_that_runs_long_is_named_while_it_runs(self):
        self.write("test_wait.py", WAITS)
        proc = self.start_suite("--slow-after", "0.2")
        assert proc.stdout is not None
        lines = []
        for line in proc.stdout:
            lines.append(line)
            if "still running after" in line:
                (self.tmp / "release").write_text("x")
        self.assertEqual(proc.wait(), 0, "".join(lines))
        self.assertRegex(
            "".join(lines), r"run-tests: still running after \d+s: test_wait\.WaitTest\.test_waits"
        )

    def test_sigterm_lets_the_test_clean_up_ends_every_worker_and_exits_143(self):
        self.write("test_wait.py", WAITS)
        proc = self.start_suite()
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.kill(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate(timeout=DEADLINE_S)
        self.assertEqual(proc.returncode, 143, out)
        self.assertIn("run-tests: stopped by signal 15", out)
        self.assertIn("run-tests: worker 0 was in test_wait.WaitTest.test_waits", out)
        self.assertTrue((self.tmp / "cleaned").exists(), "the finally block of the test ran")
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_sigterm_reaches_a_worker_that_was_started_with_the_interrupt_ignored(self):
        self.write("test_wait.py", WAITS)
        proc = self.start_suite(interrupt_ignored=True)
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.kill(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate(timeout=DEADLINE_S)
        self.assertEqual(proc.returncode, 143, out)
        self.assertTrue((self.tmp / "cleaned").exists(), "the finally block of the test ran")
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))

    def test_an_interrupt_to_the_script_alone_lets_the_test_clean_up(self):
        self.write("test_wait.py", WAITS)
        proc = self.start_suite()
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.kill(proc.pid, signal.SIGINT)
        out, _ = proc.communicate(timeout=DEADLINE_S)
        self.assertEqual(proc.returncode, 130, out)
        self.assertTrue((self.tmp / "cleaned").exists(), "the finally block of the test ran")
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_ctrl_c_reaches_a_worker_twice_and_the_clean_up_still_ends(self):
        # A terminal sends the interrupt to the whole group, and the script sends it to
        # its workers again.
        self.write("test_wait.py", WAITS)
        proc = self.start_suite()
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.killpg(proc.pid, signal.SIGINT)
        out, _ = proc.communicate(timeout=DEADLINE_S)
        self.assertEqual(proc.returncode, 130, out)
        self.assertTrue((self.tmp / "cleaned").exists(), "the finally block of the test ran")
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))

    def test_a_second_sigterm_does_not_cut_the_stop_short(self):
        self.write("test_stubborn.py", STUBBORN)
        proc = self.start_suite()
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.kill(proc.pid, signal.SIGTERM)
        self.wait_for("the worker to take the interrupt", (self.tmp / "caught").exists)
        os.kill(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate(timeout=DEADLINE_S)
        self.assertEqual(proc.returncode, 143, out)
        self.assertNotIn("Traceback", out)
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_workers_end_when_the_script_is_killed(self):
        self.write("test_wait.py", WAITS)
        proc = self.start_suite()
        self.wait_for("the test to start", (self.tmp / "pid").exists)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=DEADLINE_S)
        # The worker that has no class ends at once. The other one ends at the end of its
        # test, when it finds nobody to give the result to.
        (self.tmp / "release").write_text("x")
        self.wait_for("every worker to end", lambda: self.group_is_gone(proc.pid))


def load_script():
    spec = importlib.util.spec_from_file_location("run_tests_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass looks its module up while it is built
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


class TestTheResultsAreTheDiscoveredTests(unittest.TestCase):
    """The check that no test dropped out, on results that a real run cannot easily give."""

    def setUp(self) -> None:
        self.script = load_script()
        self.expected = collections.Counter(["m.T.test_a", "m.T.test_b"])

    def results(self, *ids: str) -> list[tuple[str, str, float, str]]:
        return [(name, "ok", 0.0, "") for name in ids]

    def test_the_discovered_tests_once_each_is_complete(self):
        found = self.script.incomplete(self.expected, self.results("m.T.test_b", "m.T.test_a"))
        self.assertEqual(found, [])

    def test_a_test_that_discovery_found_twice_must_give_two_results(self):
        twice = collections.Counter(["m.T.test_a", "m.T.test_a"])
        both = self.results("m.T.test_a", "m.T.test_a")
        self.assertEqual(self.script.incomplete(twice, both), [])
        self.assertEqual(
            self.script.incomplete(twice, both[:1]), ["1 tests gave no result: m.T.test_a"]
        )

    def test_a_missing_a_doubled_and_an_unasked_result_are_each_named(self):
        cases = {
            "1 tests gave no result: m.T.test_b": ("m.T.test_a",),
            "1 tests gave a result that discovery did not ask for: m.T.test_a": (
                "m.T.test_a",
                "m.T.test_a",
                "m.T.test_b",
            ),
            "1 tests gave a result that discovery did not ask for: m.T.test_c": (
                "m.T.test_a",
                "m.T.test_b",
                "m.T.test_c",
            ),
        }
        for problem, ids in cases.items():
            with self.subTest(problem):
                self.assertEqual(
                    self.script.incomplete(self.expected, self.results(*ids)), [problem]
                )


class TestOneListOfHomeVariables(unittest.TestCase):
    def test_the_runner_sets_the_variables_that_the_fixture_helper_sets(self):
        self.assertEqual(set(load_script().HOME_LAYOUT), set(home_env(Path("/tmp/x"))))


if __name__ == "__main__":
    unittest.main()
